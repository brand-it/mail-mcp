# mail-mcp

An MCP (Model Context Protocol) server that reads, sends, and organizes mail over IMAP/SMTP. Built for iCloud, but works with any IMAP/SMTP server. Exposes tools for listing folders, listing and searching messages, reading a message, sending mail, and organizing messages (labels, moves, archive, junk, folders).

Serves the **streamable-HTTP** MCP transport (default port `13082`).

## Tools

All tools take an optional `account` argument (see [Multi-account & token access](#multi-account--token-access)) — by default every call uses the env-var `default` account.

| Tool | Description |
|---|---|
| `list_folders` | List mail folders (INBOX, Sent Messages, Drafts, Junk, user folders) with unseen counts. |
| `list_messages` | Most recent N messages in a folder (default INBOX, N default 20, cap 100): uid, subject, from, date, snippet, flagged/unread. |
| `search_messages` | IMAP SEARCH within a folder: optional sender, subject, since/before dates, unread. Same result shape as `list_messages`. |
| `read_message` | One message by uid: full headers (from, to, cc, subject, date, message-id) + text body (text/plain preferred; HTML with tags stripped otherwise). Lists attachment filenames; their content is not returned. |
| `mark_read` | Mark a message read or unread: `uid`, optional `folder`, `unread` flag (default marks read). Toggles the `\Seen` flag. |
| `star` | Star or unstar a message: `uid`, optional `folder`, `starred` flag (default stars). Toggles the `\Flagged` flag. |
| `send_message` | Send via SMTP STARTTLS (port 587): to, subject, body (text or html), optional cc/bcc. Returns the Message-ID. |
| `add_labels` | Add labels to a message: `uid`, `labels` (list), optional `folder`. iCloud has no native labels — each label is a mailbox holding a copy of the message (the model iCloud's own web UI uses). Label mailboxes are created on first use; re-adding a label is a no-op. |
| `remove_labels` | Remove labels from a message: delete its copies from the label mailboxes. The message in its folder is untouched. |
| `move_message` | Move a message to another folder: `uid`, `to_folder` (must exist — `create_folder` first), optional source `folder`. |
| `archive_message` | Archive a message: move it to the "Archive" folder (created when the account has none). |
| `move_to_junk` | Move a message to the "Junk" folder (created when the account has none). |
| `create_folder` | Create a new mail folder (also pre-creates a label mailbox). |
| `delete_folder` | Delete an empty mail folder (e.g. a label you no longer use). Refuses INBOX and non-empty folders. |

## Quick start (Docker)

```bash
docker run -d \
  --name mail-mcp \
  -e IMAP_USER=you@icloud.com \
  -e IMAP_PASSWORD=xxxx-xxxx-xxxx-xxxx \
  -p 13082:13082 \
  ghcr.io/brand-it/mail-mcp:latest
```

The server logs `IMAP connect-check OK` on a successful login and exits with status 1 otherwise (that is the container healthcheck).

## Configuration

All settings are environment variables:

| Variable | Required | Default | Description |
|---|---|---|---|
| `IMAP_USER` | yes | — | IMAP username (your iCloud email). |
| `IMAP_PASSWORD` | yes | — | IMAP password — for iCloud, an **app-specific password**. |
| `IMAP_HOST` | no | `imap.mail.me.com` | IMAP server host. |
| `IMAP_PORT` | no | `993` | IMAP port (SSL). |
| `SMTP_HOST` | no | `smtp.mail.me.com` | SMTP server host. |
| `SMTP_PORT` | no | `587` | SMTP port (STARTTLS). |
| `SMTP_USER` | no | `IMAP_USER` | SMTP username. |
| `SMTP_PASSWORD` | no | `IMAP_PASSWORD` | SMTP password. |
| `MCP_HOST` | no | `0.0.0.0` | MCP server bind address. |
| `MCP_PORT` | no | `13082` | MCP server port. |
| `MAIL_CONFIG_FILE` | no | — | Path to the multi-account/tokens JSON config (see below). |
| `MAIL_CONFIG` | no | — | The same config as inline JSON, when `MAIL_CONFIG_FILE` is unset. |

### App-specific password (iCloud)

iCloud does not accept your normal account password for IMAP/SMTP. Create one at
<https://appleid.apple.com> → **Sign-in and Security → App-Specific Passwords**, and use it for `IMAP_PASSWORD` (and `SMTP_PASSWORD`, which defaults to the IMAP one).

## Gmail

Accounts whose `imap_host` is `imap.gmail.com` get the **Gmail dialect**: native labels (`X-GM-LABELS`, where one message carries many labels at once — no per-label copies), junk is the Gmail-managed `[Gmail] Spam` folder, and archive removes the `\Inbox` label (the message leaves `[Gmail] Inbox` and stays in `[Gmail] All Mail`). Every other account keeps the generic IMAP behavior above (iCloud-style label mailboxes, `Junk`/`Archive` folders).

- **App password.** Gmail requires 2-Step Verification for IMAP/SMTP. Create an app password at <https://myaccount.google.com/apppasswords> and use it for `imap_password` / `smtp_password`.
- **Empty labels persist.** Gmail auto-creates a label as a persistent empty mailbox when `STORE +X-GM-LABELS` adds a label that has never existed; removing it from the last message leaves the empty label in the namespace. The dialect deliberately does not auto-delete it — it may be a user-created label. Drop it with `delete_folder` if you want it gone.
- **Account entry.** A multi-account config with an iCloud account (env-var style) and a Gmail account:

  ```json
  {
    "accounts": {
      "icloud": { "imap_user": "you@icloud.com", "imap_password": "xxxx",
                  "smtp_user": "you@icloud.com", "smtp_password": "xxxx" },
      "gmail":  { "imap_host": "imap.gmail.com", "smtp_host": "smtp.gmail.com",
                  "imap_user": "you@gmail.com", "imap_password": "yyyy",
                  "smtp_user": "you@gmail.com", "smtp_password": "yyyy" }
    },
    "tokens": { "tok-you": ["icloud", "gmail"] }
  }
  ```

  `smtp_host` must be set on the Gmail entry — the default is iCloud's SMTP host. All four credential fields must be set on each account entry (they never fall back to the env-var values, which belong to the `default` account).
- **Multi-user.** Give each person a token that authorizes only their accounts; each person's MCP client config carries their Bearer token. Isolation is enforced by the token: a user with no token gets nothing.
- **Labels.** Created top-level (no nesting via `create_folder`). The `[Gmail]` / `[GoogleMail]` system folders are Gmail-managed and cannot be created or deleted.

## Multi-account & token access

By default the server serves one mail account (the env-var credentials) to every client. To authorize different clients for different accounts, set a JSON config via `MAIL_CONFIG_FILE` (path) or `MAIL_CONFIG` (inline JSON):

```json
{
  "accounts": {
    "work":     { "imap_user": "work@icloud.com",  "imap_password": "xxxx", "smtp_user": "work@icloud.com",  "smtp_password": "xxxx" },
    "personal": { "imap_user": "personal@icloud.com", "imap_password": "yyyy", "smtp_user": "personal@icloud.com", "smtp_password": "yyyy" }
  },
  "tokens": {
    "tok-work":     ["work"],
    "tok-personal": ["personal", "work"]
  }
}
```

- **`accounts`** — account id → credentials. The credential fields (`imap_user`, `imap_password`, `smtp_user`, `smtp_password`) must all be set on every account entry — they never fall back to the env-var values, which belong to the `default` account (falling back would log into the other provider as the default account's user). The host/port fields (`imap_host`, `imap_port`, `smtp_host`, `smtp_port`) may be omitted; they fall back to the matching env-var value, so a second same-provider account only needs its credentials. The env-var account is always available as `default` (an `accounts` entry named `default` overrides it).
- **`tokens`** — Bearer token → list of account ids the client may use.

Clients send the token as `Authorization: Bearer <token>` on the MCP requests. The token is read when the client opens its session (the `initialize` request) and authorizes that whole session: every tool call in it must name an account from the token's list (via the `account` argument; the default is `default`), otherwise the tool returns an error like `token not authorized for account 'default' (authorized: ['work'])`. An unknown token is authorized for nothing.

**Backward compatibility:** with no config set, there are no tokens and every client gets open access to the env-var account — exactly today's behavior. Once a config with tokens is set, a Bearer token is **required**: requests without one are rejected with `401 Unauthorized`, so only clients holding one of the config's tokens can reach the account.

`connect_check` (the startup healthcheck) verifies the `default` account's IMAP login, as before.

## iCloud specifics

- IMAP: `imap.mail.me.com:993` (SSL). SMTP: `smtp.mail.me.com:587` (STARTTLS).
- Apple folder names: `INBOX`, `Sent Messages`, `Drafts`, `Junk` — all tools take a `folder` argument, so callers can pass any folder name the account has.
- Politeness: Apple rate-limits IMAP. Connections are opened lazily per tool call, folders are opened read-only, reads are batched into one range FETCH per call, and nothing polls. No IDLE/push in this phase.

## Connecting an MCP client

The server speaks streamable-HTTP. Point your client at the base URL:

```
http://<host>:13082/
```

For example, an MCP client config entry:

```json
{
  "mcpServers": {
    "mail": {
      "url": "http://localhost:13082/"
    }
  }
}
```

## Build & deploy

### From the prebuilt image (recommended)

Pushing to `main` builds and publishes the image to GitHub Container Registry. Pull it:

```bash
docker pull ghcr.io/brand-it/mail-mcp:latest
```

`latest` tracks the newest `main` build. Tagged releases are also published (e.g. `ghcr.io/brand-it/mail-mcp:v1.0.0`).

### Build locally

```bash
docker build -t mail-mcp .
```

## Testing

The test suite runs without any IMAP/SMTP connection (the network layer is mocked):

```bash
python3 mail_helpers_test.py   # IMAP response / message parsing
python3 server_test.py         # the five tools, mocked IMAP/SMTP
```

Each script prints `Results: N passed, M failed` and exits non-zero on failure.

## Architecture

| Module | Purpose |
|---|---|
| `server.py` | MCP tools (list_folders, list_messages, search_messages, read_message, send_message) + IMAP/SMTP client + startup connect-check. |
| `mail_helpers.py` | IMAP LIST/STATUS/FETCH response parsing, header decoding, snippet building, HTML stripping, BODY[STRUCTURE] parsing. |

### How reads work

`list_messages` / `search_messages` issue one `UID SEARCH`, take the newest N UIDs, and fetch them in a **single range FETCH** (`UID FLAGS BODY.PEEK[HEADER] BODY.PEEK[TEXT]<0:500>`) — headers plus the first 500 bytes of the first text part, from which the snippet is built.

`read_message` issues one combined FETCH: the top-level headers plus the first 200 KB of the body. The MIME structure is parsed from that (iCloud rejects `BODY[STRUCTURE]` with a Parse Error, so the structure can't be fetched directly), the preferred text part is located (text/plain preferred, else the first text part), and only that part is then fetched in full — attachment binaries are never fetched. If the 200 KB cap truncates the structure (a text part whose headers sit beyond it), the full body is fetched and parsed instead. A simple `text/*` message is read straight from the capped body fetch.

## File structure

```
mail-mcp/
├── Dockerfile               # Container build
├── README.md                # This file
├── AGENT.md                 # Maintainer notes (dev, testing, deploy, quirks)
├── requirements.txt         # Python dependencies
├── server.py                # MCP tools (main entry point)
├── mail_helpers.py          # IMAP response / message parsing
├── mail_helpers_test.py     # Parsing tests (no network)
└── server_test.py           # Tool tests (mocked IMAP/SMTP)
```
