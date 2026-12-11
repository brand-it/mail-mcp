import os
import json
import logging
import re
import time
import imaplib
import smtplib
import contextvars
from contextlib import contextmanager
from email import message_from_bytes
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
    parse_label_list,
    rebuild_fetch_stream,
    parse_headers,
    make_snippet,
    decode_body,
    strip_html,
    walk_parts,
    preferred_text_part,
    attachment_fnames,
    part_content,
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
# How many bytes of the body read_message fetches to recover the MIME
# structure of a multipart message (iCloud rejects BODY[STRUCTURE]).
READ_BODY_CAP = 200000
# iCloud's eventual consistency: right after a burst of moves, a mailbox's
# SEARCH can report 0 messages for ~5–10 s even though STATUS says the
# folder still holds messages. An empty result on a non-empty folder is
# settled for this long and the SEARCH retried once (reads only).
SETTLE_DELAY = 1.5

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

# ── Provider dialect ──────────────────────────────────────────────────────────

# Accounts whose IMAP host is Gmail's get the Gmail dialect; every other
# host keeps today's (iCloud-flavored) behavior exactly.
GMAIL_IMAP_HOST = "imap.gmail.com"
# Gmail-managed system folders: reserved, created and managed by Gmail.
GMAIL_RESERVED_PREFIXES = ("[Gmail]", "[GoogleMail]")
# The INBOX label as Gmail reports it in X-GM-LABELS.
GMAIL_INBOX_LABEL = "\\Inbox"
GMAIL_SPAM_FOLDER = "[Gmail] Spam"
GMAIL_ALL_MAIL = "[Gmail] All Mail"


def _provider(imap_host: str) -> str:
    """'gmail' for Gmail's IMAP host, 'default' for everything else."""
    return "gmail" if (imap_host or "").lower() == GMAIL_IMAP_HOST else "default"


def _gmail_label_name(name: str) -> str:
    """The X-GM-LABELS form of a user-supplied label name (INBOX -> \\Inbox)."""
    return GMAIL_INBOX_LABEL if name.upper() == "INBOX" else name


def _gmail_label_set(client, uid: int) -> set[str]:
    """The message's labels via FETCH X-GM-LABELS (Gmail's IMAP extension).

    System labels come back as special-use flags (\\Inbox, \\Sent, ...);
    user labels as names. Raises RuntimeError when the message is missing.
    """
    status, data = client.uid("FETCH", str(uid), "X-GM-LABELS")
    if status != "OK":
        raise RuntimeError(f"FETCH X-GM-LABELS failed: {data}")
    if not data or data[0] is None:
        raise RuntimeError(f"Message not found: uid {uid}")
    records = parse_fetch_stream(rebuild_fetch_stream(data))
    if not records:
        raise RuntimeError(f"Message not found: uid {uid}")
    payload = parse_fetch_payload(records[0]["payload"])
    return set(parse_label_list(payload["items"].get("X-GM-LABELS", b"")))


def _store_gmail_labels(client, uid: int, labels: list[str], add: bool) -> None:
    """UID STORE ±X-GM-LABELS — Gmail's label extension.

    Gmail treats labels as folders and exposes them as the X-GM-LABELS
    attribute: one message carries many labels at once, and STORE
    adds/removes them without copying the message (see
    developers.google.com/workspace/gmail/imap/imap-extensions).
    """
    op = "+X-GM-LABELS" if add else "-X-GM-LABELS"
    # _quote encodes with the client's active charset (utf-8): decode it back
    # so imaplib re-encodes the STORE arg on the way out (non-ASCII labels
    # like "Café" must survive the round trip).
    names = " ".join(x.decode("utf-8") for x in (client._quote(l) for l in labels))
    status, data = client.uid("STORE", str(uid), op, f"({names})")
    if status != "OK":
        raise RuntimeError(f"STORE {op} failed for uid {uid}: {data}")

# ── Accounts & token auth ──────────────────────────────────────────────────────

# Accounts the session's Bearer token may use; None = no token (open access).
# An unknown token gets an empty set: gated, but authorized for nothing.
# The token is read from the request that opens the session (initialize):
# streamable-HTTP processes tool calls in the session's own task, so the
# value set there persists for the whole session and is isolated per session.
authorized_accounts: contextvars.ContextVar[frozenset | None] = \
    contextvars.ContextVar("mail_authorized_accounts", default=None)


# Credential fields a non-default account entry must set itself. They never
# fall back to the env-var values: those belong to the default account, and
# for a different-provider account the fallback would log into the other
# provider as the default account's user (e.g. smtp.gmail.com rejecting the
# iCloud user). Host/port fields still fall back — a second same-provider
# account legitimately omits them.
_CREDENTIAL_FIELDS = ("imap_user", "imap_password", "smtp_user", "smtp_password")


def _account_creds(account: str) -> dict:
    """Credentials for an account id: env-var values, config overrides.

    "default" is always the env-var account; any other id must be defined in
    the config's `accounts` map and must set every credential field
    (imap_user, imap_password, smtp_user, smtp_password) — a missing one
    raises a ValueError naming it, since falling back to the env-var values
    would use the default account's login. Host/port fields (imap_host,
    imap_port, smtp_host, smtp_port) still fall back to the env-var values.
    """
    creds = {
        "imap_host": IMAP_HOST, "imap_port": IMAP_PORT,
        "imap_user": IMAP_USER, "imap_password": IMAP_PASSWORD,
        "smtp_host": SMTP_HOST, "smtp_port": SMTP_PORT,
        "smtp_user": SMTP_USER, "smtp_password": SMTP_PASSWORD,
    }
    if account not in ACCOUNTS:
        if account != "default":
            raise ValueError(f"unknown account {account!r}")
        return creds
    entry = ACCOUNTS[account]
    if account != "default":
        for field in _CREDENTIAL_FIELDS:
            if not entry.get(field):
                raise ValueError(
                    f"account {account!r} is missing {field!r}: non-default "
                    f"accounts must set all of {', '.join(_CREDENTIAL_FIELDS)} "
                    f"(they never fall back to the env-var values)"
                )
    creds.update(entry)
    return creds


def _resolve_account(requested: str | None = None) -> str:
    """Resolve and check the account against the session's token.

    An explicit `requested` is used as-is. When none is given, a token that
    authorizes exactly one account resolves to it (so the user never has to
    name the account); otherwise it falls back to "default".

    No token (None) = open access — only possible when no token config is
    set, since the middleware rejects token-less requests otherwise.
    With a token, the account must be in its authorized set, else
    PermissionError.
    """
    auth = authorized_accounts.get()
    if requested:
        account = requested
    elif auth is not None and len(auth) == 1:
        account = next(iter(auth))
    else:
        account = "default"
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
    authorizes the whole session.

    With no token config, every request is open access (today's behavior).
    With a token config, a Bearer token is required: a request without one
    is rejected with 401, and an unknown token is authorized for nothing.
    """

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope.get("type") == "http":
            headers = Headers(scope=scope)
            auth = headers.get("authorization") or ""
            if auth.lower().startswith("bearer "):
                token = auth[7:].strip()
                authorized_accounts.set(TOKENS.get(token, frozenset()))
            elif TOKENS:
                body = json.dumps(
                    {"error": "Authorization: Bearer <token> required"}
                ).encode()
                await send({
                    "type": "http.response.start",
                    "status": 401,
                    "headers": [
                        (b"content-type", b"application/json"),
                        (b"content-length", str(len(body)).encode()),
                    ],
                })
                await send({"type": "http.response.body", "body": body})
                return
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


def _select(client, folder: str, readonly: bool = True) -> int | None:
    """Open a folder (EXAMINE by default) — polite: no \\Seen side effects.

    readonly=False (SELECT) is for the write tools, which must issue
    COPY/MOVE/STORE from a writable selection.

    Returns the folder's EXISTS count — the SELECT response carries it.
    iCloud rejects STATUS with an EXISTS item (BAD Parse Error), so this is
    the only cheap source of the count for the settle logic below.
    None when the server does not report it.
    """
    status, data = client.select(folder, readonly=readonly)
    if status != "OK":
        raise RuntimeError(f"Cannot open folder {folder!r}: {data}")
    m = re.match(rb"^\s*(\d+)", data[0]) if data and data[0] else None
    return int(m.group(1)) if m else None


def _fetch_messages(client, uids: list[int]) -> list[dict]:
    """Fetch headers, flags and a body snippet for the given UIDs.

    One range FETCH per call (not one request per message). Returns the
    result dicts sorted newest-first (by UID).
    """
    if not uids:
        return []
    first, last = uids[0], uids[-1]
    # iCloud rejects the RFC 3516 colon syntax for partial fetches
    # (BODY[TEXT]<0:500>) and only accepts the older RFC 2087 dot syntax
    # (BODY[TEXT]<0.500>); other servers take the colon. Try the standard
    # first, fall back to the dot.
    status, data, last_err = None, None, None
    for spec in ("(UID FLAGS BODY.PEEK[HEADER] BODY.PEEK[TEXT]<0:500>)",
                 "(UID FLAGS BODY.PEEK[HEADER] BODY.PEEK[TEXT]<0.500>)"):
        try:
            status, data = client.uid("FETCH", f"{first}:{last}", spec)
            break
        except imaplib.IMAP4.abort:
            raise
        except imaplib.IMAP4.error as e:
            last_err = e  # this partial-fetch syntax was rejected; try the next
    if status is None:
        raise RuntimeError(f"FETCH failed: {last_err}")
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
        # The server echoes the partial-fetch item back as BODY[TEXT]<0:500>
        # (colon syntax) or BODY[TEXT]<0> (dot syntax).
        text = next((v for k, v in payload["items"].items()
                     if k.startswith("BODY[TEXT]<")), b"")
        text = decode_body(text)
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


def _search_uids_settled(client, folder: str, criteria: list[str],
                         exists: int | None = None) -> list[int]:
    """UID SEARCH that survives iCloud's transient empty-mailbox state.

    Right after a burst of moves, iCloud's sync lag can make a mailbox's
    SEARCH report 0 messages for ~5–10 s even though the folder still
    holds messages (observed: list_messages returning [] for INBOX and
    Archive right after a batch of archives). An empty result for a
    folder whose EXISTS is non-zero is settled for SETTLE_DELAY and
    retried once; a non-empty result, or a genuinely empty folder, is
    returned as-is. `exists` is the folder's count from the SELECT
    response — iCloud rejects STATUS with an EXISTS item (Parse Error),
    so it is never probed. At most one extra SEARCH — no polling.
    """
    uids = _search_uids(client, criteria)
    if not uids and (exists or 0) > 0:
        logger.info(
            f"SEARCH empty but EXISTS {exists} in {folder!r} "
            f"(iCloud sync lag); settling {SETTLE_DELAY}s and retrying once"
        )
        time.sleep(SETTLE_DELAY)
        uids = _search_uids(client, criteria)
    return uids

# ── Folder / label helpers ─────────────────────────────────────────────────────

def _validate_folder_name(name: str, what: str = "folder") -> str:
    """Validate a user-supplied folder or label name; return it stripped."""
    name = (name or "").strip()
    if not name:
        raise ValueError(f"{what} name must not be empty")
    if "/" in name or "\\" in name:
        raise ValueError(f"invalid {what} name {name!r}: '/' and '\\' are not allowed")
    return name


def _existing_folders(client) -> set[str]:
    """The account's mailbox names (from LIST), as a set."""
    status, data = client.list()
    if status != "OK":
        raise RuntimeError(f"LIST failed: {data}")
    names = set()
    for line in data:
        if isinstance(line, (bytes, bytearray)) and line:
            names.add(parse_list_line(line)["name"])
    return names


def _message_id_of(client, folder: str, uid: int) -> str:
    """The message's Message-ID header — its stable identity across folders.

    A message's UID differs per folder, so cross-folder operations (labels,
    which are copies in per-label mailboxes) key on the Message-ID. Raises
    when the message is missing or has no Message-ID.
    """
    status, data = client.uid("FETCH", str(uid), "BODY.PEEK[HEADER]")
    if status != "OK":
        raise RuntimeError(f"FETCH failed: {data}")
    records = parse_fetch_stream(rebuild_fetch_stream(data))
    if not records:
        raise RuntimeError(f"Message not found: uid {uid} in {folder}")
    payload = parse_fetch_payload(records[0]["payload"])
    if payload["uid"] != uid:
        raise RuntimeError(f"Message not found: uid {uid} in {folder}")
    headers = parse_headers(payload["items"].get("BODY[HEADER]", b""))
    message_id = headers.get("Message-Id", "")
    if not message_id:
        raise RuntimeError(f"Message has no Message-ID header: uid {uid} in {folder}")
    return message_id


def _find_uids_by_message_id(client, message_id: str) -> list[int]:
    """UIDs in the *currently selected* mailbox carrying this Message-ID.

    iCloud does not implement SEARCH MESSAGEID; the HEADER criterion does.
    """
    return _search_uids(client, ["HEADER", "Message-ID", _q(message_id)])


def _uid_copy(client, uid: int, target: str) -> None:
    """UID COPY with a quoted target mailbox.

    imaplib's uid() passes the target unquoted, so folder names with spaces
    (e.g. "Sent Messages") would be a parse error on the server.
    """
    status, data = client._simple_command("UID", "COPY", str(uid), client._quote(target))
    if status != "OK":
        raise RuntimeError(f"COPY uid {uid} -> {target!r} failed: {data}")


def _uid_move(client, uid: int, target: str) -> None:
    """UID MOVE (RFC 6852) with a quoted target mailbox — see _uid_copy.

    iCloud does not advertise MOVE but implements it (verified).
    """
    status, data = client._simple_command("UID", "MOVE", str(uid), client._quote(target))
    if status != "OK":
        raise RuntimeError(f"MOVE uid {uid} -> {target!r} failed: {data}")


def _ensure_folder(client, name: str, existing: set[str]) -> None:
    """CREATE the mailbox unless it is already in `existing`."""
    if name in existing:
        return
    status, data = client.create(name)
    if status != "OK":
        raise RuntimeError(f"Cannot create folder {name!r}: {data}")
    existing.add(name)


def _check_message_exists(client, folder: str, uid: int) -> None:
    """Raise when uid is not in the currently selected folder."""
    status, data = client.uid("FETCH", str(uid), "(UID)")
    if status != "OK":
        raise RuntimeError(f"FETCH failed: {data}")
    if not data or data[0] is None:
        raise RuntimeError(f"Message not found: uid {uid} in {folder}")


def _store_flag(client, uid: int, flag: str, add: bool) -> None:
    """UID STORE +FLAGS/-FLAGS on the selected (writable) mailbox."""
    op = "+FLAGS" if add else "-FLAGS"
    status, data = client.uid("STORE", str(uid), op, f"({flag})")
    if status != "OK":
        raise RuntimeError(f"STORE {op} ({flag}) failed for uid {uid}: {data}")


def _move_to_standard(uid: int, target: str, folder: str, account: str | None,
                      action: str, create_if_missing: bool = True) -> dict:
    """Move a message to a standard mailbox (Archive / Junk), creating it
    when the account has none. Shared by archive_message / move_to_junk.
    create_if_missing=False skips the LIST + CREATE round trip when the
    target is server-managed and always exists (Gmail's [Gmail] Spam)."""
    account = _resolve_account(account)
    with imap_session(account) as client:
        _select(client, folder, readonly=False)
        _check_message_exists(client, folder, uid)
        if create_if_missing:
            existing = _existing_folders(client)
            _ensure_folder(client, target, existing)
        _uid_move(client, uid, target)
    logger.info(f"{action}: moved message {uid} from {folder} to {target}")
    return {"moved": True, "uid": uid, "from": folder, "to": target}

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
        exists = _select(client, folder)
        uids = _search_uids_settled(client, folder, ["ALL"], exists=exists)[-limit:]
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
        exists = _select(client, folder)
        uids = _search_uids_settled(client, folder, criteria, exists=exists)[-limit:]
        result = _fetch_messages(client, uids)
    logger.info(f"Search in {folder} returned {len(result)} messages")
    return result


def _fetch_full_body(client, uid: int) -> bytes:
    """The message's full body (BODY.PEEK[TEXT]) — the fallback for when the
    capped structure fetch is truncated."""
    status, data = client.uid("FETCH", str(uid), "BODY.PEEK[TEXT]")
    if status != "OK":
        raise RuntimeError(f"FETCH failed: {data}")
    precs = parse_fetch_stream(rebuild_fetch_stream(data))
    if not precs:
        raise RuntimeError(f"Message not found: uid {uid}")
    ppayload = parse_fetch_payload(precs[0]["payload"])
    return next((v for k, v in ppayload["items"].items()
                 if k.startswith("BODY[TEXT]")), b"")


def _fetch_part(client, uid: int, part_no: str, cte: str | None,
                charset: str | None) -> str:
    """The full text of one part: fetch BODY.PEEK[<part_no>] and decode it.

    The part's CTE/charset come from the structure parse (iCloud's part
    literals carry no part headers of their own).
    """
    status, data = client.uid("FETCH", str(uid), f"BODY.PEEK[{part_no}]")
    if status != "OK":
        raise RuntimeError(f"FETCH failed: {data}")
    precs = parse_fetch_stream(rebuild_fetch_stream(data))
    if not precs:
        raise RuntimeError(f"Message not found: uid {uid}")
    ppayload = parse_fetch_payload(precs[0]["payload"])
    raw = ppayload["items"].get(f"BODY[{part_no}]", b"")
    return part_content(raw, cte, charset)


def _text_of_part(part) -> tuple[str, bool]:
    """(text, is_html) from a fully-parsed text part (CTE + charset decoded)."""
    raw = part.get_payload(decode=True) or b""
    text = decode_body(raw, part.get_content_charset())
    if part.get_content_type().lower() == "text/html":
        return strip_html(text), True
    return text, False


def _read_body(client, uid: int, header_raw: bytes, body_raw: bytes) -> tuple[str, bool, list[str]]:
    """(body, is_html, attachments) for a message.

    Recovers the MIME structure from the top-level headers plus the capped
    body fetch, then fetches only the preferred text part in full —
    attachment binaries are never fetched. Falls back to a full-body fetch
    when the cap truncates the structure.
    """
    structure = message_from_bytes(header_raw + b"\r\n" + body_raw)
    top_ct = structure.get_content_type().lower()

    if top_ct.startswith("text/"):
        # Simple message: the body is the (possibly capped) body fetch.
        if len(body_raw) >= READ_BODY_CAP:
            body_raw = _fetch_full_body(client, uid)
        text = part_content(
            body_raw,
            structure.get("Content-Transfer-Encoding"),
            structure.get_content_charset(),
        )
        is_html = top_ct == "text/html"
        if is_html:
            text = strip_html(text)
        return text, is_html, attachment_fnames(structure)

    preferred = preferred_text_part(structure)
    if preferred is None:
        if len(body_raw) >= READ_BODY_CAP:
            # The cap may have cut the structure: re-parse the full body.
            full = _fetch_full_body(client, uid)
            structure = message_from_bytes(header_raw + b"\r\n" + full)
            preferred = preferred_text_part(structure)
        if preferred is None:
            return "", False, attachment_fnames(structure)
        # The full body is in hand — take the part's content from the parse.
        text, is_html = _text_of_part(preferred)
        return text, is_html, attachment_fnames(structure)

    part_no = next(no for no, p in walk_parts(structure) if p is preferred)
    text = _fetch_part(
        client, uid, part_no,
        preferred.get("Content-Transfer-Encoding"),
        preferred.get_content_charset(),
    )
    is_html = preferred.get_content_type().lower() == "text/html"
    if is_html:
        text = strip_html(text)
    return text, is_html, attachment_fnames(structure)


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
        attachment filenames; their content is not returned.
    """
    account = _resolve_account(account)
    with imap_session(account) as client:
        _select(client, folder)
        # iCloud rejects BODY[STRUCTURE] (Parse Error), so the structure is
        # recovered from the top-level headers plus a capped body fetch; the
        # text part is then fetched in full on its own.
        status, data = client.uid(
            "FETCH", str(uid),
            f"(UID FLAGS BODY.PEEK[HEADER] BODY.PEEK[TEXT]<0.{READ_BODY_CAP}>)",
        )
        if status != "OK":
            raise RuntimeError(f"FETCH failed: {data}")
        records = parse_fetch_stream(rebuild_fetch_stream(data))
        if not records:
            raise RuntimeError(f"Message not found: uid {uid} in {folder}")
        payload = parse_fetch_payload(records[0]["payload"])
        if payload["uid"] != uid:
            raise RuntimeError(f"Message not found: uid {uid} in {folder}")
        header_raw = payload["items"].get("BODY[HEADER]", b"")
        body_raw = next((v for k, v in payload["items"].items()
                         if k.startswith("BODY[TEXT]")), b"")
        headers = parse_headers(header_raw)
        body, is_html, attachments = _read_body(client, uid, header_raw, body_raw)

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
        "attachments": attachments,
    }
    logger.info(f"Read message {uid} from {folder}")
    return result


@mcp.tool()
def mark_read(
    uid: int,
    folder: str = DEFAULT_FOLDER,
    unread: bool = False,
    account: str | None = None,
) -> dict:
    """Mark a message read or unread.

    Args:
        uid: The message UID (from list_messages / search_messages).
        folder: Folder the message is in (default INBOX).
        unread: Set True to mark the message unread; the default marks it read.
        account: Mail account id from the mail config (default: the env-var
            "default" account).

    Returns:
        {"uid", "folder", "read"} — `read` is the message's state after the
        change.
    """
    account = _resolve_account(account)
    with imap_session(account) as client:
        _select(client, folder, readonly=False)
        _check_message_exists(client, folder, uid)
        _store_flag(client, uid, "\\Seen", add=not unread)
    logger.info(f"{'Unmarked read' if unread else 'Marked read'} message {uid} in {folder}")
    return {"uid": uid, "folder": folder, "read": not unread}


@mcp.tool()
def star(
    uid: int,
    folder: str = DEFAULT_FOLDER,
    starred: bool = True,
    account: str | None = None,
) -> dict:
    """Star or unstar a message (the \\Flagged flag).

    Args:
        uid: The message UID (from list_messages / search_messages).
        folder: Folder the message is in (default INBOX).
        starred: Set False to unstar; the default stars the message.
        account: Mail account id from the mail config (default: the env-var
            "default" account).

    Returns:
        {"uid", "folder", "starred"} — `starred` is the message's state
        after the change.
    """
    account = _resolve_account(account)
    with imap_session(account) as client:
        _select(client, folder, readonly=False)
        _check_message_exists(client, folder, uid)
        _store_flag(client, uid, "\\Flagged", add=starred)
    logger.info(f"{'Unstarred' if not starred else 'Starred'} message {uid} in {folder}")
    return {"uid": uid, "folder": folder, "starred": starred}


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


@mcp.tool()
def add_labels(
    uid: int,
    labels: list[str],
    folder: str = DEFAULT_FOLDER,
    account: str | None = None,
) -> dict:
    """Add labels to a message.

    Gmail accounts use native X-GM-LABELS: one message carries many labels at
    once, added with UID STORE +X-GM-LABELS (no copies). Every other account
    keeps the iCloud model — each label is a mailbox holding a copy of the
    message (the model iCloud's own web UI uses for labels). A message
    carries a label when a copy of it is in the label's mailbox. Label
    mailboxes are created on first use; adding a label the message already
    has is a no-op.

    Args:
        uid: The message UID (from list_messages / search_messages).
        labels: Label names to add (e.g. ["Taxes", "HomeCare"]).
        folder: Folder the message is in (default INBOX).
        account: Mail account id from the mail config (default: the env-var
            "default" account).

    Returns:
        {"uid", "folder", "added", "already_labeled"} — which labels were
        added and which the message already had.
    """
    if not labels:
        raise ValueError("labels: at least one label is required")
    clean = [_validate_folder_name(l, "label") for l in labels]
    account = _resolve_account(account)
    provider = _provider(_account_creds(account)["imap_host"])
    if provider == "gmail":
        if any(n.startswith(GMAIL_RESERVED_PREFIXES) for n in clean):
            raise ValueError(
                "labels with the [Gmail]/[GoogleMail] prefix are Gmail-managed "
                "and cannot be added (use move_to_junk / archive_message)")
        with imap_session(account) as client:
            _select(client, folder, readonly=False)
            _check_message_exists(client, folder, uid)
            current = _gmail_label_set(client, uid)
            gm = {n: _gmail_label_name(n) for n in clean}
            to_add = [n for n in clean if gm[n] not in current]
            already = [n for n in clean if gm[n] in current]
            if to_add:
                existing = _existing_folders(client)
                for name in to_add:
                    if gm[name] != GMAIL_INBOX_LABEL:
                        _ensure_folder(client, name, existing)
                for name in to_add:
                    _store_gmail_labels(client, uid, [gm[name]], add=True)
        logger.info(f"Added labels {to_add} to message {uid} in {folder} (already: {already})")
        return {"uid": uid, "folder": folder, "added": to_add, "already_labeled": already}
    with imap_session(account) as client:
        _select(client, folder)
        message_id = _message_id_of(client, folder, uid)
        existing = _existing_folders(client)
        for name in clean:
            _ensure_folder(client, name, existing)
        added, already = [], []
        for name in clean:
            _select(client, name)
            if _find_uids_by_message_id(client, message_id):
                already.append(name)
                continue
            _select(client, folder, readonly=False)
            _uid_copy(client, uid, name)
            added.append(name)
    logger.info(f"Added labels {added} to message {uid} in {folder} (already: {already})")
    return {"uid": uid, "folder": folder, "added": added, "already_labeled": already}


@mcp.tool()
def remove_labels(
    uid: int,
    labels: list[str],
    folder: str = DEFAULT_FOLDER,
    account: str | None = None,
) -> dict:
    """Remove labels from a message.

    Gmail accounts use native X-GM-LABELS: labels are removed with
    UID STORE -X-GM-LABELS (the message is not copied or deleted). Every
    other account keeps the iCloud model — the message's copies are deleted
    from the label mailboxes (all of them, if duplicated); the original is
    untouched. Removing a label the message does not have is a no-op.

    Args:
        uid: The message UID (from list_messages / search_messages).
        labels: Label names to remove.
        folder: Folder the message is in (default INBOX).
        account: Mail account id from the mail config (default: the env-var
            "default" account).

    Returns:
        {"uid", "folder", "removed", "not_labeled"}.
    """
    if not labels:
        raise ValueError("labels: at least one label is required")
    clean = [_validate_folder_name(l, "label") for l in labels]
    account = _resolve_account(account)
    provider = _provider(_account_creds(account)["imap_host"])
    if provider == "gmail":
        with imap_session(account) as client:
            _select(client, folder, readonly=False)
            _check_message_exists(client, folder, uid)
            current = _gmail_label_set(client, uid)
            gm = {n: _gmail_label_name(n) for n in clean}
            to_remove = [n for n in clean if gm[n] in current]
            not_labeled = [n for n in clean if gm[n] not in current]
            for name in to_remove:
                _store_gmail_labels(client, uid, [gm[name]], add=False)
        logger.info(f"Removed labels {to_remove} from message {uid} in {folder} (absent: {not_labeled})")
        return {"uid": uid, "folder": folder, "removed": to_remove, "not_labeled": not_labeled}
    with imap_session(account) as client:
        _select(client, folder)
        message_id = _message_id_of(client, folder, uid)
        existing = _existing_folders(client)
        removed, not_labeled = [], []
        for name in clean:
            if name not in existing:
                not_labeled.append(name)
                continue
            _select(client, name, readonly=False)
            uids = _find_uids_by_message_id(client, message_id)
            if not uids:
                not_labeled.append(name)
                continue
            for u in uids:
                status, data = client.uid("STORE", str(u), "+FLAGS", "(\\Deleted)")
                if status != "OK":
                    raise RuntimeError(f"STORE \\Deleted failed for uid {u} in {name!r}: {data}")
            status, data = client.expunge()
            if status != "OK":
                raise RuntimeError(f"EXPUNGE failed in {name!r}: {data}")
            removed.append(name)
    logger.info(f"Removed labels {removed} from message {uid} in {folder} (absent: {not_labeled})")
    return {"uid": uid, "folder": folder, "removed": removed, "not_labeled": not_labeled}


@mcp.tool()
def move_message(
    uid: int,
    to_folder: str,
    folder: str = DEFAULT_FOLDER,
    account: str | None = None,
) -> dict:
    """Move a message to another folder (it is removed from the source folder).

    Args:
        uid: The message UID (from list_messages / search_messages).
        to_folder: Destination folder name. It must exist — use
            create_folder first for a new one.
        folder: Folder the message is in (default INBOX).
        account: Mail account id from the mail config (default: the env-var
            "default" account).

    Returns:
        {"moved": True, "uid", "from", "to"}.
    """
    to_folder = _validate_folder_name(to_folder)
    if to_folder == folder:
        raise ValueError("to_folder must differ from the source folder")
    account = _resolve_account(account)
    with imap_session(account) as client:
        _select(client, folder, readonly=False)
        _check_message_exists(client, folder, uid)
        _uid_move(client, uid, to_folder)
    logger.info(f"Moved message {uid} from {folder} to {to_folder}")
    return {"moved": True, "uid": uid, "from": folder, "to": to_folder}


@mcp.tool()
def archive_message(uid: int, folder: str = DEFAULT_FOLDER, account: str | None = None) -> dict:
    """Archive a message.

    Gmail accounts remove the \\Inbox label (UID STORE -X-GM-LABELS): the
    message leaves [Gmail] Inbox and stays in [Gmail] All Mail (plus any
    other labels) — exactly what Gmail's own archive button does. Every
    other account moves it to the "Archive" folder, created when the
    account has none.

    Args:
        uid: The message UID (from list_messages / search_messages).
        folder: Folder the message is in (default INBOX).
        account: Mail account id from the mail config (default: the env-var
            "default" account).

    Returns:
        {"moved": True, "uid", "from", "to"} — or, on Gmail, a message that
        is not in [Gmail] Inbox comes back with moved: False and a reason.
    """
    account = _resolve_account(account)
    provider = _provider(_account_creds(account)["imap_host"])
    if provider == "gmail":
        # Gmail archive = remove the \Inbox label: the message leaves
        # [Gmail] Inbox and stays in [Gmail] All Mail (plus any other labels)
        # — exactly what Gmail's own archive button does. The alternative,
        # moving to a user "Archive" label, would leave the message carrying
        # that label: not native archive semantics.
        with imap_session(account) as client:
            _select(client, folder, readonly=False)
            _check_message_exists(client, folder, uid)
            if GMAIL_INBOX_LABEL not in _gmail_label_set(client, uid):
                return {"moved": False, "uid": uid, "from": folder, "to": folder,
                        "reason": "message is not in [Gmail] Inbox; nothing to archive"}
            _store_gmail_labels(client, uid, [GMAIL_INBOX_LABEL], add=False)
        logger.info(f"Archived message {uid} (removed \\Inbox label in {folder})")
        return {"moved": True, "uid": uid, "from": folder, "to": GMAIL_ALL_MAIL}
    return _move_to_standard(uid, "Archive", folder, account, "archived")


@mcp.tool()
def move_to_junk(uid: int, folder: str = DEFAULT_FOLDER, account: str | None = None) -> dict:
    """Move a message to junk.

    Gmail accounts move it to the Gmail-managed [Gmail] Spam folder (always
    exists: no folder creation). Every other account moves it to the "Junk"
    folder, created when the account has none.

    Args:
        uid: The message UID (from list_messages / search_messages).
        folder: Folder the message is in (default INBOX).
        account: Mail account id from the mail config (default: the env-var
            "default" account).

    Returns:
        {"moved": True, "uid", "from", "to"}.
    """
    account = _resolve_account(account)
    provider = _provider(_account_creds(account)["imap_host"])
    if provider == "gmail":
        # [Gmail] Spam is Gmail-managed and always exists: no folder creation,
        # no LIST round trip.
        return _move_to_standard(uid, GMAIL_SPAM_FOLDER, folder, account,
                                 "junked", create_if_missing=False)
    return _move_to_standard(uid, "Junk", folder, account, "junked")


@mcp.tool()
def create_folder(name: str, account: str | None = None) -> dict:
    """Create a new mail folder (also used to pre-create a label mailbox).

    Gmail accounts: labels are created top-level; the [Gmail] / [GoogleMail]
    system folders are Gmail-managed and cannot be created.

    Args:
        name: Folder name — no '/' or '\\'.
        account: Mail account id from the mail config (default: the env-var
            "default" account).

    Returns:
        {"created": name}. Fails when the folder already exists.
    """
    name = _validate_folder_name(name)
    account = _resolve_account(account)
    provider = _provider(_account_creds(account)["imap_host"])
    if provider == "gmail" and name.startswith(GMAIL_RESERVED_PREFIXES):
        raise ValueError(f"folder {name!r} is Gmail-managed and cannot be created")
    with imap_session(account) as client:
        status, data = client.create(name)
        if status != "OK":
            raise RuntimeError(f"Cannot create folder {name!r}: {data}")
    logger.info(f"Created folder {name}")
    return {"created": name}


@mcp.tool()
def delete_folder(name: str, account: str | None = None) -> dict:
    """Delete an empty mail folder (e.g. a label that is no longer used).

    Refuses to delete INBOX or a folder that still holds messages. Gmail
    accounts: the [Gmail] / [GoogleMail] system folders are Gmail-managed and
    cannot be deleted.

    Args:
        name: Folder name.
        account: Mail account id from the mail config (default: the env-var
            "default" account).

    Returns:
        {"deleted": name}.
    """
    name = _validate_folder_name(name)
    account = _resolve_account(account)
    provider = _provider(_account_creds(account)["imap_host"])
    if provider == "gmail" and name.startswith(GMAIL_RESERVED_PREFIXES):
        raise ValueError(f"folder {name!r} is Gmail-managed and cannot be deleted")
    if name.upper() == "INBOX":
        raise ValueError("INBOX cannot be deleted")
    with imap_session(account) as client:
        exists = _select(client, name)
        uids = _search_uids_settled(client, name, ["ALL"], exists=exists)
        if uids:
            raise RuntimeError(
                f"Folder {name!r} is not empty ({len(uids)} messages); move them out first"
            )
        status, data = client.delete(name)
        if status != "OK":
            raise RuntimeError(f"Cannot delete folder {name!r}: {data}")
    logger.info(f"Deleted folder {name}")
    return {"deleted": name}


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
