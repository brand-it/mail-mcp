# AGENT.md — mail-mcp

Read this before working on the project. It explains how the system works end to end, the invariants that must hold, and how to verify your changes.

## What this is

`mail-mcp` is an **MCP (Model Context Protocol) server** that reads, sends, and organizes mail over **IMAP/SMTP**. It is built for iCloud (IMAP `imap.mail.me.com:993`, SMTP `smtp.mail.me.com:587` STARTTLS) but works with any IMAP/SMTP backend. It exposes fourteen tools — `list_folders`, `list_messages`, `search_messages`, `read_message`, `mark_read`, `star`, `send_message`, plus message organization: `add_labels`, `remove_labels`, `move_message`, `archive_message`, `move_to_junk`, `create_folder`, `delete_folder` — and serves the **streamable-HTTP** MCP transport on port `13082`.

An MCP *client* (an LLM harness, an MCP gateway, LibreChat, etc.) connects to the server's URL and calls the tools. The server talks to the mail servers using Python's stdlib `imaplib` (IMAP4_SSL), `smtplib`, and `email` — no third-party protocol library. This repo is the *server*; it is not a client.

## Data flow

```
MCP client (gateway / LLM)
   │  streamable-HTTP, POST /mcp, Authorization: Bearer <token> (optional)
   ▼
TokenAuthMiddleware (ASGI)  ──  Bearer token → authorized account ids (ContextVar)
   ▼
server.py  ── FastMCP("icloud-mail") ── @mcp.tool() functions (each: _resolve_account)
   │  imaplib.IMAP4_SSL (per-account creds: env vars, or MAIL_CONFIG accounts map)
   │  smtplib.SMTP + STARTTLS
   ▼
Mail servers (iCloud)  ──  a named folder (default INBOX)
```

- On startup `server.py` verifies the `default` account's IMAP login (`connect_check`) and **exits 1** if it fails. This is what makes the container's healthcheck meaningful — bad credentials = unhealthy container, not a silent running process.
- **Token auth is per-session.** The `TokenAuthMiddleware` maps the request's Bearer token to its authorized account ids and stores that in a `ContextVar`. The mcp SDK processes tool calls in the session's own long-lived task (messages are enqueued through memory streams, not handled in the HTTP request task), so the value the session task inherits is the one set by the **initialize** request that opened the session — that token authorizes the whole session, isolated per session. With no token config, no token = open access (today's behavior). With a token config, a request without a Bearer token is rejected with 401 before it reaches the app; an unknown token = authorized for nothing.
- Each tool takes an optional `account` argument (default `default`). `_resolve_account` denies it with `PermissionError` when the session's token doesn't cover it. Account credentials come from `MAIL_CONFIG_FILE` / `MAIL_CONFIG` (JSON: `accounts` map + `tokens` map). The env-var account stays available as `default`; for any other account id, the credential fields (`imap_user`, `imap_password`, `smtp_user`, `smtp_password`) must all be set in the entry — they never fall back to the env-var values, which belong to the default account (a cross-provider fallback would log into the other provider as the default account's user). The host/port fields still fall back, so a second same-provider account only needs its credentials.
- Each tool call opens a fresh `get_client()` (a new `IMAP4_SSL` connection) and closes it when the call ends. There is no connection pool and no IDLE — Apple rate-limits IMAP, so the server never polls.
- Folders are opened read-only (`select(folder, readonly=True)` → EXAMINE) so reads never set `\Seen`.
- Reads are batched: one `UID SEARCH` + one range `UID FETCH` per tool call, not one request per message.

## The five tools (behavior contract)

| Tool | Required | Notes |
|---|---|---|
| `list_folders` | — | `LIST` + per-folder `STATUS (UNSEEN)`. Returns `{name, unread}`; `unread` is None when the server doesn't report it. |
| `list_messages` | — | `folder` default INBOX, `limit` default 20, **cap 100**. Newest-first. |
| `search_messages` | — | `from_`, `subject`, `since`/`before` (YYYY-MM-DD), `unread`. String criteria are IMAP-quoted by the server (imaplib does not quote them). Same result shape as `list_messages`. |
| `read_message` | `uid` | + `folder`. Headers + text body (text/plain preferred, else HTML with tags stripped). `attachments` = filenames only; **attachment content is never fetched** (except the full-body fallback when the structure cap is truncated — see Invariant 4). |
| `mark_read` | `uid` | + `folder`, `unread` flag (default marks read). Writable select + `UID STORE +FLAGS/-FLAGS (\Seen)`. Returns `{uid, folder, read}`. |
| `star` | `uid` | + `folder`, `starred` flag (default stars). Writable select + `UID STORE +FLAGS/-FLAGS (\Flagged)`. Returns `{uid, folder, starred}`. |
| `send_message` | `to`, `subject`, `body` | `cc`/`bcc` optional, `html` flag. STARTTLS on 587. Returns `{sent, message_id, to, cc}`. |
| `add_labels` | `uid`, `labels` | + `folder`. iCloud: labels are per-label mailboxes holding a copy of the message; label mailboxes are created on first use; re-adding is a no-op. Gmail: native `X-GM-LABELS` (one message in many labels, no copies). Returns `{uid, folder, added, already_labeled}`. |
| `remove_labels` | `uid`, `labels` | + `folder`. iCloud: deletes the message's copies from the label mailboxes (all of them, if duplicated); the original is untouched. Gmail: removes via `X-GM-LABELS`. Returns `{uid, folder, removed, not_labeled}`. |
| `move_message` | `uid`, `to_folder` | + `folder`. `UID MOVE` to an existing folder (the target must exist — `create_folder` first). Returns `{moved, uid, from, to}`. |
| `archive_message` | `uid` | + `folder`. iCloud: move to "Archive", created when the account has none. Gmail: remove the `\Inbox` label (the message stays in `[Gmail] All Mail`). |
| `move_to_junk` | `uid` | + `folder`. iCloud: move to "Junk", created when the account has none. Gmail: move to the Gmail-managed `[Gmail] Spam`. |
| `create_folder` | `name` | CREATE a mailbox. Fails when it exists. Gmail: `[Gmail]`/`[GoogleMail]` names are refused. |
| `delete_folder` | `name` | DELETE an empty mailbox (refuses INBOX and non-empty folders; e.g. dropping a label). Gmail: `[Gmail]`/`[GoogleMail]` names are refused. |

All tools also take `account` (optional, default `default`) — the mail account to use; gated by the session's Bearer token when one was presented (see Data flow).

Every list/search result has: `uid`, `subject`, `from`, `date`, `snippet` (~300 chars), `flagged`, `unread`. **`uid` is the only stable handle** — always resolve it via a read before acting on a message.

## Invariants that must hold

These are the load-bearing constraints. Breaking any of them is a bug, not a style choice.

1. **No secrets in the repo.** Credentials are runtime env vars only (`IMAP_USER`, `IMAP_PASSWORD`, `SMTP_USER`, `SMTP_PASSWORD`, …). The source must build and run without any credential baked in. Scan before pushing: `grep -rniE 'ghp_|xoxb-|password\s*=\s*[\"\x27][A-Za-z0-9]|token\s*=\s*[\"\x27][A-Za-z0-9]' .`
2. **Polite IMAP.** Open connections lazily per call, reuse within the call, close after. No IDLE, no polling, no per-message fetch loops. One range FETCH per read call.
3. **Read-only folders.** Reads use `select(folder, readonly=True)`. A read must never change `\Seen` or move mail. (The write tools — labels, moves — use writable selects, which is their job.)
4. **No attachment binaries.** `read_message` recovers the MIME structure from the top-level headers plus a capped body fetch (200 KB — iCloud rejects `BODY[STRUCTURE]`), then fetches only the preferred text part. It must not fetch attachment parts; the one exception is the documented full-body fallback when the cap truncates the structure (a text part whose headers sit beyond 200 KB).
5. **Stdlib protocol.** `imaplib` + `smtplib` + `email`. Only add a third-party protocol library if stdlib parsing proves genuinely broken for a real server, and say so in the commit/report.
6. **Token auth is additive, never blocking.** No `MAIL_CONFIG*` set = no tokens = open access to the env-var account, exactly today's behavior. A Bearer token may only *restrict* (to its authorized accounts), never grant beyond the config. An unknown token must be treated as authorized for nothing, not as open. Once a token config is set, a token-less request is rejected with 401 (the middleware gates before the app) — the open-access path only exists when no config is set.

## The build → image → deploy pipeline

The whole point of this setup: **the NAS never builds the image.** It pulls from GitHub Container Registry (GHCR), which GitHub Actions builds on every push to `main`.

```
edit in ~/apps/mail-mcp
   │  git commit + push origin main
   ▼
GitHub Actions (.github/workflows/build-and-publish.yml)
   ├─ test job: runs both *_test.py (must pass)
   └─ docker job (needs: test): builds + pushes to GHCR
          ├─ ghcr.io/brand-it/mail-mcp:latest   (main only)
          └─ ghcr.io/brand-it/mail-mcp:vX.Y.Z   (from a v* tag)
   ▼
NAS: docker compose pull mail-mcp + up -d --force-recreate + restart mcp-gateway
```

Key mechanics:
- **`latest` only updates on `main`.** The workflow's metadata tag uses `enable={{is_default_branch}}`, so pushing a `v*` tag publishes a versioned image *without* clobbering `latest`.
- **Tag a release** with `git tag vX.Y.Z && git push origin vX.Y.Z` to publish a versioned image.
- **GHCR package visibility:** new packages default to **private**. Making it public needs the `packages` scope (or the GitHub UI: repo → Packages → mail-mcp → Settings → Visibility → Public). The NAS pulls fine with its own token either way.

## Testing

The test suite runs **without any IMAP/SMTP connection** — the network layer is mocked. This is deliberate: it makes the suite fast, deterministic, and safe to run anywhere (including CI). Two scripts, each exits non-zero on failure and prints `Results: N passed, M failed`:

- `mail_helpers_test.py` — the parsers: LIST/STATUS lines, the FETCH stream/payload parser (literals, quoted strings, evil bodies), header decoding (RFC 2047), snippets, HTML stripping, BODY[STRUCTURE] parsing.
- `server_test.py` — the fourteen tools against `FakeIMAP` (records every command, returns canned byte streams) and `FakeSMTP`, plus a stateful `FakeIMAPStore` for the write tools (folders hold message dicts; COPY/MOVE/STORE/EXPUNGE mutate it; it mirrors iCloud's verified behavior, including the dot partial-fetch syntax). **If you change how `server.py` issues IMAP commands, update the fakes' canned responses and command assertions in the same change** — they encode the current command contract (readonly select, one SEARCH, one range FETCH, combined headers+capped-body then text-part for reads, quoted COPY/MOVE targets).

Run locally: `pip install -r requirements.txt` then run each script. CI runs the same loop in the `test` job; it is a hard gate on the `docker` job, so a broken test blocks the image build.

## Known quirks (iCloud-specific)

- **App-specific password required.** The normal iCloud account password is rejected for IMAP/SMTP. Use an app-specific password for both `IMAP_PASSWORD` and `SMTP_PASSWORD`.
- **Folder names are quoted and Apple-specific.** `LIST` returns `"Sent Messages"`, `"Junk"`, etc. — the parser handles quoted names with escaped quotes; callers pass folder names through as-is.
- **Rate limiting.** Apple throttles IMAP aggressively. Symptoms: `ConnectionResetError` or `* BYE` on bursts. The per-call, batched design exists to stay under the limit; don't reintroduce polling or per-message fetches.
- **`SEARCH ALL` is O(folder).** Every list/search returns the folder's full UID list before the newest-N slice. Fine for normal folders; for very large INBOXes this is the heaviest part of the read path. IMAP has no "last N UIDs" primitive, so keep it a single SEARCH — just don't add more round trips.
- **imaplib FETCH data shape.** `uid('FETCH', ...)` returns a list of bytes lines *and* `(line, literal_bytes)` tuples (literals are split out; the `* N FETCH` framing is stripped). `rebuild_fetch_stream` restores the wire stream; don't `b"".join` the data list directly.
- **`BODY[TEXT]` on multipart** fetches the first text/* part — used only for the 500-byte snippet in list/search. `read_message` recovers the structure from the top-level headers plus a capped `BODY.PEEK[TEXT]` fetch instead, so a multipart with HTML-then-plain still prefers the plain part.
- **iCloud rejects `BODY[STRUCTURE]`.** Any FETCH that includes `BODY[STRUCTURE]` (alone or combined) fails with `BAD [b'Parse Error']`. The structure must come from parsing the message bytes (top-level headers + body), which is what `read_message` does.
- **iCloud part fetches carry no part headers.** `BODY[<n>]` on a leaf part returns the content only, still CTE-encoded (the CTE/charset must come from the structure parse); on a multipart part it returns the part's headers plus the whole nested body. `mail_helpers.part_content` handles both shapes (iCloud and standard servers, which do include part headers).
- **`EXAMINE` does not stop `STORE` on iCloud.** A `UID STORE +FLAGS` issued against a read-only selection still succeeds (verified: it set `\Flagged` under EXAMINE). Reads stay side-effect-free because they only issue `PEEK` fetches; the flag tools use writable selects anyway, but don't rely on EXAMINE for write protection.
- **imaplib does not quote SEARCH criteria strings.** `server._q()` quotes them; if you add new criteria, quote strings the same way.
- **imaplib does not quote COPY/MOVE target mailboxes.** `uid("MOVE", uid, "Sent Messages")` is a server-side parse error. `server._uid_copy` / `_uid_move` go through `client._simple_command("UID", ..., client._quote(target))` instead.
- **iCloud partial-fetch syntax is the dot, not the colon.** `BODY.PEEK[TEXT]<0:500>` (RFC 3516) is rejected with `BAD Parse Error`; `BODY.PEEK[TEXT]<0.500>` (RFC 2087) works and the server echoes the item back as `BODY[TEXT]<0>`. `_fetch_messages` tries the colon first and falls back to the dot, so other backends keep working.
- **Labels are mailboxes, not flags.** iCloud has no `X-GM-LABELS`; a label is a top-level mailbox holding a copy of the message (what iCloud's web UI does). Cross-folder identity is the Message-ID header (`UID SEARCH HEADER Message-ID "<...>"` — iCloud does not implement `SEARCH MESSAGEID`). UIDs are per-folder: a moved/copied message gets a fresh UID in the target.
- **`MOVE` works although not advertised.** iCloud's CAPABILITY omits MOVE (RFC 6852), but `UID MOVE` is implemented and verified; the move tools use it (atomic, one round trip).
- **Deletes lag.** `STORE \Deleted` + `EXPUNGE` works, but iCloud's push-service sync means a fresh connection sees the removal only after ~5–10 s. Don't verify a removal in the same connection the write ran in.
- **Searches lag after a burst of writes.** iCloud's push-service sync means a mailbox's `UID SEARCH` can report 0 messages for ~5–10 s right after a burst of moves, even though the folder still holds messages (observed 2026-12-09: `list_messages` returning `[]` for INBOX and Archive right after archiving 25 messages, while `list_folders` still reported the real unread count). `list_messages`, `search_messages` and the `delete_folder` guard settle `SETTLE_DELAY` (1.5 s) and re-issue the SEARCH once when it comes back empty for a folder whose `EXISTS` is non-zero; a still-empty result is returned as-is. The `EXISTS` count comes from the `SELECT` response (the only cheap source — see the STATUS quirk below), so at most one extra SEARCH per call — no polling.
- **iCloud rejects `STATUS` with an `EXISTS` item.** `STATUS <folder> (EXISTS)` and `(EXISTS UNSEEN)` both come back `BAD [b'Parse Error']`; only single-item `(UNSEEN)` works. The folder's `EXISTS` count must therefore be read from the `SELECT` response (`_select` returns it), never probed with `STATUS`.

## Gmail (imap.gmail.com)

Accounts whose `imap_host` is `imap.gmail.com` (case-insensitive) get the **Gmail dialect**; every other host keeps the iCloud-flavored behavior above exactly. There is no config surface for the dialect — it is keyed off the resolved account's `imap_host` (`_provider` in `server.py`).

- **Labels are `X-GM-LABELS`, not mailboxes.** Read via `UID FETCH <uid> X-GM-LABELS` (the label set arrives as ASTRINGs: system labels as special-use flags `\Inbox`, `\Sent`, `\Drafts`, `\Junk`, `\Trash`; user labels by name, quoted when they contain a space). Written via `UID STORE <uid> +X-GM-LABELS / -X-GM-LABELS (label …)` — Gmail's documented IMAP extension (<https://developers.google.com/workspace/gmail/imap/imap-extensions>). One message carries many labels at once; there are no per-label copies, so `add_labels`/`remove_labels` never COPY/EXPUNGE.
- **UIDs are stable across labels.** The same UID in every label a message carries — unlike iCloud's per-folder UIDs, where a copy gets a fresh UID in the target. `add_labels`/`remove_labels`/`archive_message` act on the message's UID directly.
- **Archive removes the `\Inbox` label.** That is the native Gmail archive: the message leaves `[Gmail] Inbox` and stays in `[Gmail] All Mail` (plus any other labels). The alternative — moving to a user "Archive" label — would leave the message carrying that label, which is not native archive semantics. Archiving a message that is not in `[Gmail] Inbox` is a no-op (`moved: False`).
- **Junk is `[Gmail] Spam`.** Gmail-managed and always exists, so `move_to_junk` moves there without creating a folder and without a LIST round trip.
- **`[Gmail]` / `[GoogleMail]` are reserved.** `create_folder` and `delete_folder` refuse names with these prefixes (Gmail manages those folders), and `add_labels` refuses them with a `ValueError` before any IMAP command (use `move_to_junk` / `archive_message`). `remove_labels` is deliberately asymmetric: a reserved name simply isn't in the `X-GM-LABELS` set, so it comes back as `not_labeled`. `[Gmail] All Mail` holds every message but is not a label.
- **Non-ASCII label names are a pre-existing charset limit.** imaplib's default encoding is ascii (UTF-8 only after `ENABLE`, which Gmail does not advertise): a label like `Café` fails inside `imaplib._quote`, on the Gmail and the iCloud paths alike. Labels with spaces work fine (quoted ASTRINGs).
- **Empty labels persist.** Gmail auto-creates a label as a persistent empty mailbox when `STORE +X-GM-LABELS` adds a label that has never existed; removing the label from the last message leaves the empty label in the namespace. The dialect deliberately does not auto-delete it — it may be a user-created label. `delete_folder` drops it when empty.
- **Tests.** `FakeGmailStore` in `server_test.py` models the label-as-folder tree (one message pool, labels as folders, stable UIDs, `X-GM-LABELS` FETCH/STORE, COPY/MOVE as label add/remove); the canned `GMAIL_LIST_LINES` covers the read path against the `[Gmail]` tree.

## How to verify a change

1. **Unit level:** run the affected `*_test.py` (or the whole loop). Green is required.
2. **No-creds path:** `python3 server.py` with no env vars must log a clear `IMAP connect-check failed` and exit 1.
3. **Image level:** push to `main`, watch the Actions run (`gh run watch`). Both `test` and `docker` must be green; confirm the image landed in GHCR.
4. **Deploy level:** on the NAS, `docker compose pull mail-mcp && docker compose up -d --force-recreate mail-mcp && docker compose restart mcp-gateway`. Confirm the container is healthy and the log shows `IMAP connect-check OK`.
5. **End-to-end:** through the live MCP tools, `list_folders` → `list_messages` → `read_message` on a known message → `send_message` to yourself. Confirm the read-back matches and the send lands.

## File layout

```
mail-mcp/
├── AGENT.md                 # this file
├── README.md                # public user docs (usage, config, build/deploy)
├── Dockerfile
├── requirements.txt
├── .gitignore
├── .github/workflows/build-and-publish.yml   # CI: test + build/push to GHCR
├── server.py                # MCP tools + IMAP/SMTP client (entry point)
├── mail_helpers.py          # IMAP response / message parsing
├── mail_helpers_test.py     # parsing tests (no network)
└── server_test.py           # tool tests (mocked IMAP/SMTP)
```
